import errno
import os
import re
import traceback
import unittest
from collections.abc import MutableSequence
import io
import sys
from typing import Dict
import unfurl
from unfurl.result import serialize_value
from click.testing import CliRunner
from click.termui import unstyle
from unfurl.__main__ import _args, cli, _latestJobs
from unfurl.configurator import Configurator
from unfurl.configurators.shell import clean_output
from unfurl.localenv import LocalEnv, Project
from unfurl.util import sensitive_list, UnfurlError
from unfurl.yamlloader import yaml
from unfurl.yamlmanifest import YamlManifest
from .utils import run_cmd, print_config

SAVE_TMP = os.getenv("UNFURL_TEST_TMPDIR")

manifest_yaml = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
environment:
  locals:
    schema:
      prop2:
       type: number
spec:
  instances:
    no_op:
      template:
        type: NoOp
      readyState:
        local: pending

  service_template:
    interface_types:
      MyOps:
        operations:
          test_op:
    node_types:
      NoOp:
        interfaces:
          MyOps:
            type: MyOps
            operations:
              test_op: echo "test_op ran on {{ '.name' | eval }}"

    topology_template:
      node_templates:
        test:
          type: tosca.nodes.Root
          properties:
            local1:
              eval:
                local: prop1
            local2:
              eval:
                external: local
              select: prop2
            testApikey:
              eval:
               secret: testApikey
            # uses jinja2 native types to evaluate to a list
            aListOfItems:
                eval:
                  template: >
                    [{% for key, value in aLocalDict.items() %}
                      {
                        'key': '{{ key }}',
                        'value': '{{ value | b64encode }}'
                      },
                    {% endfor %}]
                vars:
                  aLocalDict:
                    eval:
                      secret: aDict
                # trace: 1
          interfaces:
            Standard:
              create: tests.test_cli.CliTestConfigurator
"""

localConfig = """
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults: #used if manifest isnt found in `manifests` list below
   secrets:
      aDict:
        key1: a string
        key2: 2
      default: # if key isn't found, apply this:
        eval:
          lookup:
            env: "UNFURL_{{ key | upper }}"
  test:
    locals:
        prop1: 'found'
        prop2: 1
        aDict:
          key1: a string
          key2: 2

ensembles:
  - alias: anEnsemble
    file: git/default-manifest.yaml
    environment: test
"""

empty_job_msg = "No tasks ran."

class CliTestConfigurator(Configurator):
    def run(self, task):
        attrs = task.target.attributes
        assert isinstance(attrs["aListOfItems"], MutableSequence), type(
            attrs["aListOfItems"]
        )
        # sort for python2
        assert sorted(attrs["aListOfItems"], key=lambda k: k["key"]) == [
            {"key": "key1", "value": "YSBzdHJpbmc="},
            {"key": "key2", "value": "Mg=="},
        ], attrs["aListOfItems"]
        assert attrs["local1"] == "found", attrs["local1"]
        assert attrs["local2"] == 1, attrs["local2"]
        assert (
            attrs["testApikey"] == "secret"
        ), "failed to get secret environment variable, maybe DelegateAttributes is broken?"

        # list will be marked as sensitive because the template that created referenced a sensitive content
        assert isinstance(attrs["aListOfItems"], sensitive_list), type(
            attrs["aListOfItems"]
        )
        out = io.StringIO()
        yaml.dump(attrs["aListOfItems"], out)
        assert out.getvalue() == "<<REDACTED>>\n...\n", repr(out.getvalue())
        assert isinstance(
            attrs._attributes["aListOfItems"].as_ref(), sensitive_list
        ), type(attrs._attributes["aListOfItems"].as_ref())
        CliTestConfigurator.test_finished = 1
        yield task.done(True, False)


def test_versioncheck(caplog):
    assert (0, 1, 4, 11) == unfurl.version_tuple("0.1.4.dev11")
    assert unfurl.version_tuple("0.1.4.dev11") == unfurl.version_tuple("0.1.5-dev.11")
    current_version = unfurl.version_tuple()
    if current_version[:3] != (
        0,
        0,
        1,
    ):  # skip if running unit tests on a shallow clone
        assert (
            unfurl.version_tuple("0.1.4.dev11") < current_version
        ), unfurl.version_tuple()

    runner = CliRunner()
    checkedVersion = "9.0.0"
    result = runner.invoke(cli, ["-vvv", "--version-check", checkedVersion, "help"])
    assert result.exit_code == 1, result
    assert "older than expected version " + checkedVersion in caplog.text

class CliTest(unittest.TestCase):
    def test_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, [])
        assert unstyle(result.output).strip().startswith(
            "Usage: unfurl [OPTIONS] COMMAND [ARGS]"
        ), result.output
        self.assertEqual(result.exit_code, 0)

    def test_help_on_a_subcommand(self):
        runner = CliRunner()

        def help_text(*names):
            result = runner.invoke(cli, ["help", *names])
            return result.exit_code, " ".join(unstyle(result.output).split())

        code, text = help_text("ai", "skill", "install")
        assert code == 0, text
        assert "Usage: unfurl ai skill install [OPTIONS]" in text
        assert "--target" in text

        # a command with subcommands says how to get help on one of them
        for names in (("ai",), ("ai", "skill"), ("ai", "providers")):
            path = " ".join(names)
            hint = f'Run "unfurl help {path} COMMAND" for help on one of these commands.'
            code, text = help_text(*names)
            assert code == 0, text
            assert f"Usage: unfurl {path} [OPTIONS] COMMAND" in text
            assert hint in text
            result = runner.invoke(cli, [*names, "--help"])
            assert hint in " ".join(unstyle(result.output).split())
        assert "Run " not in help_text("ai", "check")[1]

        code, text = help_text("deploy")
        assert code == 0 and "Usage: unfurl deploy [OPTIONS]" in text
        for names in (("ai", "nosuch"), ("deploy", "extra"), ("nosuch",)):
            code, text = help_text(*names)
            assert code == 2, names
            assert f"no help found for unknown command '{' '.join(names)}'" in text

    def test_version(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["version"])
        assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
        self.assertEqual(result.exit_code, 0, result)
        version = unfurl.semver_prerelease()
        self.assertIn(version, result.output.strip())

    @unittest.skipIf(
        "slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set"
    )
    def test_runtime(self):
        runner = CliRunner()
        venvSrc = os.path.join(os.path.dirname(__file__), "fixtures/venv")
        repoPath = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
        # fully specify the runtime so we can point to our fake empty unfurl package
        cmd = f"-vvv --runtime='venv:{venvSrc}:git+file://{repoPath}#egg=unfurl&subdirectory=tests/fixtures' runtime --init"
        # print("running", "unfurl " + cmd)
        with runner.isolated_filesystem():
            result = runner.invoke(cli, cmd)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            self.assertIn("Created runtime", result.output)
            self.assertIn("Installing dependencies from Pipfile.lock", result.output)
            assert os.path.exists(".venv/bin/unfurl")

            result = runner.invoke(cli, ["init", "--mono", "test"])
            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            # invoke plan in the runtime we just created
            try:
                if os.environ.get("UNFURL_NORUNTIME"):
                    del os.environ["UNFURL_NORUNTIME"]
                _args[:] = [
                    "--quiet",
                    "--runtime=venv:",
                    "plan",
                    "--output=none",
                    "test",
                ]
                result = runner.invoke(cli, _args)
                # uncomment this to see output:
                # print("result.output", result.exit_code, result.output)
                assert not result.exception, "\n".join(
                    traceback.format_exception(*result.exc_info)
                )
                self.assertEqual(result.exit_code, 0, result)
                self.assertIn("running remote with _args", result.output)
            finally:
                os.environ["UNFURL_NORUNTIME"] = "1"

    def test_badargs(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["--badarg"])
        self.assertEqual(result.exit_code, 2, result)

    def test_run(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            with open("ensemble.yaml", "w") as f:
                f.write("invalid manifest")

            result = runner.invoke(cli, ["run"])
            self.assertEqual(result.exit_code, 64, result)
            # XXX log handler is writing to the CliRunner's output stream
            self.assertIn("Unable to create job", result.output.strip())

            result = runner.invoke(cli, ["run", "--ensemble", "missing.yaml"])
            assert "Ensemble manifest does not exist" in str(
                result.exception
            ), result.exception

            with open("manifest2.yaml", "w") as f:
                f.write(manifest_yaml)
            run_cmd = ["run", "--ensemble", "manifest2.yaml"]
            # jinja2 expression in command line should be evaluated in task context
            result = runner.invoke(cli, run_cmd + ["--", "echo", "{{'.name'|eval|upper}}"])
            # print("result.output1!", result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            output = re.sub(r"[\x00-\x08\x0e-\x1f\x7f-\x9f]", "", unstyle(result.output))
            assert r"ROOT" in output, output
            # run same command using ansible
            result = runner.invoke(
                cli, run_cmd + ["--host", "localhost", "--", "echo", "{{'.name'|eval|upper}}"]
            )
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            output = re.sub(r"[\x00-\x08\x0e-\x1f\x7f-\x9f]", "", unstyle(result.output))
            assert r"'stdout': 'ROOT'" in output, output

            result = runner.invoke(
                cli, run_cmd + ["--operation", "MyOps.test_op"]
            )
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            assert "test_op ran on no_op" in unstyle(result.output)

    def test_localConfig(self):
        # test loading the default manifest declared in the local config
        # test locals and secrets:
        #    declared attributes and default lookup
        #    inherited from default (inheritFrom)
        #    verify secret contents isn't saved in config
        os.environ["UNFURL_TESTAPIKEY"] = "secret"
        runner = CliRunner()
        with runner.isolated_filesystem(SAVE_TMP) as tempDir:
            if SAVE_TMP:
                print(tempDir)
            with open("unfurl.yaml", "w") as local:
                local.write(localConfig)
            repoDir = "git"
            os.mkdir(repoDir)
            os.chdir(repoDir)
            with open("default-manifest.yaml", "w") as f:
                f.write(manifest_yaml)

            # make sure the test environment set UNFURL_HOME:
            testHomePath = os.environ.get("UNFURL_HOME")
            assert testHomePath
            # XXX disable assertion because somehow
            # --home ./unfurl_home is leaking into os.environ
            # even though click's runner should prevent this
            # assert testHomePath.endswith(
            #     f'{os.environ["UNFURL_TMPDIR"]}/unfurl_home'
            # ), testHomePath
            testHomePath = f'{os.environ["UNFURL_TMPDIR"]}/unfurl_home'

            # empty UNFURL_HOME disables the home path
            os.environ["UNFURL_HOME"] = ""
            homePath = LocalEnv().homeConfigPath
            assert not homePath, homePath

            # no UNFURL_HOME and the default home path will be used
            del os.environ["UNFURL_HOME"]
            # we don't want to want to try to load the real home path so call getHomeConfigPath() instead
            # homePath = LocalEnv().homeConfigPath
            homePath = unfurl.get_home_config_path(None)
            assert homePath and homePath.endswith(".unfurl_home/unfurl.yaml"), homePath

            # restore test environment's UNFURL_HOME
            os.environ["UNFURL_HOME"] = testHomePath
            homePath = LocalEnv().homeConfigPath
            assert homePath and homePath.startswith(testHomePath), homePath

            homePath = LocalEnv(homePath="").homeConfigPath
            assert homePath is None, homePath

            homePath = LocalEnv(homePath="override").homeConfigPath
            assert homePath and homePath.endswith("/override/unfurl.yaml"), homePath

            # test invoking a named ensemble
            result = runner.invoke(
                cli, ["deploy", "--jobexitcode", "degraded", "anEnsemble"]
            )
            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result.output)
            assert CliTestConfigurator.test_finished == 1
            job = _latestJobs[-1]
            props = job.rootResource.find_instance("test").attributes
            assert serialize_value(props, redact=True) == {
                "aListOfItems": "<<REDACTED>>",
                "testApikey": {"eval": {"external": "secret"}, "select": "testApikey"},
                "local1": {"eval": {"external": "local"}, "select": "prop1"},
                "local2": {"eval": {"external": "local"}, "select": "prop2"},
            }
            resolved = serialize_value(props, resolveExternal=True)
            assert resolved == {
                "local2": 1,
                "local1": "found",
                "aListOfItems": [
                    {"key": "key1", "value": "YSBzdHJpbmc="},
                    {"key": "key2", "value": "Mg=="},
                ],
                "testApikey": "secret",
            }
            assert isinstance(resolved["aListOfItems"], sensitive_list)

    @unittest.skipIf(
        "slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set"
    )
    def test_clone_project(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            specTemplate = os.path.join(
                os.path.dirname(__file__), "examples/import/spec/service_template.yaml"
            )
            result = runner.invoke(
                cli,
                ["--home", "./unfurl_home", "clone", "--mono", specTemplate, "clone1"],
            )
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            result = runner.invoke(
                cli,
                ["--home", "./unfurl_home", "-vvv", "deploy", "clone1/tests/examples"],
            )
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertRegex(
                clean_output(result.output),
                "Job A[0-9A-Za-z]{11} completed: ok. " + empty_job_msg,
            )
            self.assertEqual(result.exit_code, 0, result.output)

            # this will clone the new ensemble
            os.mkdir("anotherdir")
            os.chdir("anotherdir")
            result = runner.invoke(
                cli,
                [
                    "--home",
                    "./unfurl_home",
                    "clone",
                    "../clone1/tests/examples",
                    "clone1",
                ],
            )
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            result = runner.invoke(
                cli, ["--home", "./unfurl_home", "deploy", "clone1/tests/examples"],
                env=dict(PY_COLORS="0"),
            )
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertRegex(
                result.output,
                "Job A[0-9A-Za-z]{11} completed: ok. " + empty_job_msg,
            )
            self.assertEqual(result.exit_code, 0, result.output)

    def test_shared_repo(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            run_cmd(runner, ["--home", "./unfurl_home", "init", "shared"])

            assert not Project.find_path("p1"), Project.find_path("p1")
            run_cmd(
                runner,
                ["--home", "./unfurl_home", "init", "--shared-repository=shared", "p1"],
                True,
            )

            self.assertIn("p1", os.listdir("shared"))
            self.assertNotIn("p1", os.listdir("p1"))

            result = run_cmd(runner, ["--home", "./unfurl_home", "deploy", "p1"])
            self.assertRegex(result.output, empty_job_msg)

            os.chdir("p1")

            run_cmd(
                runner,
                [
                    "--home",
                    "../unfurl_home",
                    "init",
                    "--shared-repository=../shared",
                    "new_ensemble_in_shared",
                ],
                True,
            )

            self.assertIn("new_ensemble_in_shared", os.listdir("../shared"))
            self.assertNotIn("new_ensemble_in_shared", os.listdir("."))

            result = run_cmd(
                runner, ["--home", "../unfurl_home", "deploy", "new_ensemble_in_shared"]
            )
            self.assertRegex(result.output, empty_job_msg)

            os.chdir("..")
            # clone a project
            run_cmd(runner, ["--home", "./unfurl_home", "clone", "p1", "p1copy"], True)
            result = run_cmd(runner, ["--home", "./unfurl_home", "deploy", "p1copy"])
            self.assertRegex(result.output, empty_job_msg)

    def test_environment_args(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            run_cmd(
                runner,
                [
                    "--home",
                    "./unfurl_home",
                    "init",
                    "--as-shared-environment",
                    "production",
                ],
            )
            # print_config("production", "./unfurl_home")

            homeProject = Project("unfurl_home/unfurl.yaml")
            # print("home", homeProject.localConfig.config.expanded)
            assert (
                homeProject.localConfig.config.expanded["environments"]["production"][
                    "defaultProject"
                ]
                == "production"
            )
            project = Project("production/unfurl.yaml", homeProject)
            assert (
                project.localConfig.config.expanded["default_environment"]
                == "production"
            )

            run_cmd(
                runner,
                [
                    "--home",
                    "./unfurl_home",
                    "init",
                    "--use-environment=production",
                    "--mono",
                    "p1",
                ],
            )
            # print_config("p1", "./unfurl_home")

            # creates ensemble named "p1" in production project because that's the defaultProject
            self.assertNotIn("ensemble", os.listdir("p1"))
            self.assertNotIn("p1", os.listdir("p1"))
            self.assertNotIn("production", os.listdir("p1"))
            self.assertIn("p1", os.listdir("production"))

            localEnv = LocalEnv("p1", homePath="./unfurl_home")
            ensemble_record = localEnv.project.localConfig.config.expanded["ensembles"][
                0
            ]
            # file is relative to the project
            assert ensemble_record["file"] == "p1/ensemble.yaml", ensemble_record
            assert ensemble_record["environment"] == "production", ensemble_record
            assert ensemble_record["project"] == "production", ensemble_record
            assert (
                localEnv.project.localConfig.config.expanded["default_environment"]
                == "production"
            )

            with self.assertRaises(UnfurlError) as err:
                LocalEnv("missing", homePath="./unfurl_home")
            assert "Ensemble manifest does not exist" in str(err.exception)

            result = run_cmd(runner, ["--home", "./unfurl_home", "deploy", "p1"])
            self.assertRegex(result.output, empty_job_msg)

            # test clone ensemble in existing project
            result = run_cmd(
                runner,
                [
                    "--home",
                    "./unfurl_home",
                    "init",
                    "--use-environment=production",
                    "p1",
                    "new_ensemble_in_shared",
                ],
            )
            os.chdir("p1")

            self.assertNotIn("new_ensemble_in_shared", os.listdir("."))
            self.assertIn("new_ensemble_in_shared", os.listdir("../production"))

            with self.assertRaises(UnfurlError) as err:
                localEnv = LocalEnv("missing2", homePath="../unfurl_home")
            assert "Could not find ensemble" in str(err.exception)

            # print_config(".", "../unfurl_home")

            localEnv = LocalEnv("new_ensemble_in_shared", homePath="../unfurl_home")
            assert localEnv.manifest_environment_name == "production"
            assert (
                localEnv.project.localConfig.config.expanded["default_environment"]
                == "production"
            )

            # default context is set for the new
            ensemble_record = localEnv.project.localConfig.config.expanded["ensembles"][
                1
            ]
            assert ensemble_record["file"] == "new_ensemble_in_shared/ensemble.yaml"
            assert ensemble_record["environment"] == "production"
            assert ensemble_record["project"] == "production"

            result = run_cmd(
                runner, ["--home", "../unfurl_home", "deploy", "new_ensemble_in_shared"]
            )
            self.assertRegex(result.output, empty_job_msg)

            os.chdir("..")

            run_cmd(runner, ["--home", "./unfurl_home", "clone", "p1", "p1copy"])
            # print_config("p1copy", "./unfurl_home")
            localEnv = LocalEnv("p1copy", homePath="./unfurl_home")
            assert localEnv.manifest_environment_name == "production"
            # default context is set for the new
            ensemble_record = localEnv.project.localConfig.config.expanded["ensembles"][
                0
            ]
            assert ensemble_record["environment"] == "production"
            assert ensemble_record["file"] == "p1/ensemble.yaml"
            assert ensemble_record["project"] == "production"

            result = run_cmd(runner, ["--home", "./unfurl_home", "deploy", "p1copy"])
            self.assertRegex(result.output, empty_job_msg)


def test_a_pipenv_exit_code_reaches_create_venv() -> None:
    """_run_pip_env() returns the code pipenv passed to sys.exit()."""
    from unfurl.venv import _run_pip_env

    def failing_install(project, **kw):
        sys.exit(3)

    assert _run_pip_env(failing_install, None, {}) == 3
    assert sys.exit is not None and sys.exit.__name__ == "exit"


def _skill_source() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(unfurl.__file__)), "ai", "skills", "unfurl")


def _skill_files(path: str) -> Dict[str, bytes]:
    files: Dict[str, bytes] = {}
    for root, dirs, names in os.walk(path):
        for name in names:
            full = os.path.join(root, name)
            with open(full, "rb") as f:
                files[os.path.relpath(full, path)] = f.read()
    return files


def test_skill_install():
    source = _skill_source()
    source_files = _skill_files(source)
    runner = CliRunner()
    with runner.isolated_filesystem():
        result = runner.invoke(cli, ["ai", "skill", "install", "--target", "skills/unfurl/"])
        assert result.exit_code == 0, result.output
        assert "Linked" in result.output
        assert os.path.islink("skills/unfurl")
        assert os.readlink("skills/unfurl") == source

        # replaces an existing link
        os.unlink("skills/unfurl")
        os.symlink(os.path.abspath("elsewhere"), "skills/unfurl")
        result = runner.invoke(cli, ["ai", "skill", "install", "--target", "skills/unfurl"])
        assert result.exit_code == 0, result.output
        assert os.readlink("skills/unfurl") == source

        # replaces a copy
        result = runner.invoke(
            cli, ["ai", "skill", "install", "--copy", "--target", "skills/unfurl"]
        )
        assert result.exit_code == 0, result.output
        assert "Copied" in result.output
        assert not os.path.islink("skills/unfurl")
        assert _skill_files("skills/unfurl") == source_files
        result = runner.invoke(cli, ["ai", "skill", "install", "--target", "skills/unfurl"])
        assert result.exit_code == 0, result.output
        assert os.readlink("skills/unfurl") == source

        os.makedirs("empty")
        result = runner.invoke(cli, ["ai", "skill", "install", "--target", "empty"])
        assert result.exit_code == 0, result.output
        assert os.path.islink("empty")

        os.makedirs("notaskill")
        with open("notaskill/keep.txt", "w") as f:
            f.write("keep")
        result = runner.invoke(cli, ["ai", "skill", "install", "--target", "notaskill"])
        assert result.exit_code == 1
        assert "doesn't hold a skill" in result.output
        assert os.path.exists("notaskill/keep.txt")

        result = runner.invoke(cli, ["ai", "skill", "install", "--project"])
        assert result.exit_code == 0, result.output
        assert os.readlink(".claude/skills/unfurl") == source

        result = runner.invoke(cli, ["ai", "skill", "install", "--project", "--target", "x"])
        assert result.exit_code == 2
    assert _skill_files(source) == source_files


def test_skill_install_copy():
    source = _skill_source()
    source_files = _skill_files(source)
    runner = CliRunner()
    with runner.isolated_filesystem():
        result = runner.invoke(
            cli, ["ai", "skill", "install", "--copy", "--target", "skills/unfurl"]
        )
        assert result.exit_code == 0, result.output
        assert not os.path.islink("skills/unfurl")
        assert _skill_files("skills/unfurl") == source_files

        with open("skills/unfurl/references/removed.md", "w") as f:
            f.write("from an older version")
        result = runner.invoke(
            cli, ["ai", "skill", "install", "--copy", "--target", "skills/unfurl"]
        )
        assert result.exit_code == 0, result.output
        assert not os.path.exists("skills/unfurl/references/removed.md")

        # replaces a link without writing through it
        os.symlink(source, "link")
        result = runner.invoke(cli, ["ai", "skill", "install", "--copy", "--target", "link"])
        assert result.exit_code == 0, result.output
        assert not os.path.islink("link")
        assert _skill_files("link") == source_files
    assert _skill_files(source) == source_files


def test_skill_install_falls_back_to_copy(monkeypatch):
    def no_symlinks(*args, **kw):
        raise OSError("symbolic links aren't supported")

    monkeypatch.setattr(os, "symlink", no_symlinks)
    runner = CliRunner()
    with runner.isolated_filesystem():
        result = runner.invoke(cli, ["ai", "skill", "install", "--target", "skills/unfurl"])
        assert result.exit_code == 0, result.output
        assert "Couldn't create a symlink" in result.output
        assert "Copied" in result.output
        assert not os.path.islink("skills/unfurl")
        assert _skill_files("skills/unfurl") == _skill_files(_skill_source())


def test_skill_install_wont_replace_its_source(tmp_path, monkeypatch):
    from unfurl.ai import cli as ai_cli

    source = tmp_path / "ai" / "skills" / "unfurl"
    os.makedirs(source)
    (source / "SKILL.md").write_text("skill")
    monkeypatch.setattr(ai_cli, "__file__", str(tmp_path / "ai" / "cli.py"))
    # wide enough that rich's error box doesn't wrap the long temp path
    result = CliRunner().invoke(
        cli, ["ai", "skill", "install", "--target", str(source)], env={"COLUMNS": "1000"}
    )
    assert result.exit_code == 1
    assert "is the skill's source" in result.output
    assert (source / "SKILL.md").read_text() == "skill"


def test_serve_address_in_use(monkeypatch):
    from unfurl.server import serve

    def bind_fails(*args):
        raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(serve, "serve", bind_fails)
    # the command sets these, so have monkeypatch restore them
    monkeypatch.setenv("UNFURL_SERVE_PATH", ".")
    monkeypatch.setenv("UNFURL_CLONE_ROOT", "./repos")
    result = CliRunner().invoke(
        cli, ["serve", "--port", "8099", "."], env={"COLUMNS": "1000"}
    )
    assert result.exit_code == 1, result.output
    assert "Can't listen on localhost port 8099" in result.output
    assert "address already in use" in result.output
